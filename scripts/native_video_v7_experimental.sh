#!/bin/zsh
# Explicit native-video v8 experiment entry.  v6 start_resolve_agent.sh remains the default.

set -euo pipefail

PROJECT_ROOT="${0:A:h:h}"
PYTHON_BIN="${PROJECT_ROOT}/.venv-native-video/bin/python"
if [[ ! -x "${PYTHON_BIN}" ]]; then
  print -u2 "Missing isolated MLX-VLM environment: ${PYTHON_BIN}"
  exit 1
fi

print "Native video v8 experimental Mac entry (v6 default is unchanged)."
read "input_dir?Input video directory or archive root: "
read "media_file?Optional single media path relative to the root (blank scans all videos): "
read "include_images?Include image files? [y/N] "
if [[ "${include_images:l}" == "y" || "${include_images:l}" == "yes" ]]; then
  print -u2 "v8 currently accepts video-only directories; choose v6 for mixed media."
  exit 2
fi
default_output="${PROJECT_ROOT}/native_video_databases/${input_dir:t}/semantic-index.sqlite"
read "output_db?SQLite output path (blank: ${default_output}): "
output_db="${output_db:-${default_output}}"
read "policy?Video policy [full/segmented/auto] (default auto): "
policy="${policy:-auto}"
read "detail?Video detail [fast/balanced/high] (default balanced): "
case "${detail:l}" in
  fast) max_edge=960 ;;
  ""|balanced) max_edge=960 ;;
  high) max_edge=1920 ;;
  *)
    print -u2 "Unknown video detail: ${detail}"
    exit 2
    ;;
esac
read "source_root_id?Stable logical source-root name/UUID: "
read "resume?Resume unfinished work? [y/N] "

args=(
  --input "${input_dir}"
  --output "${output_db}"
  --source-root-id "${source_root_id}"
  --primary-model "mlx-community/Qwen3.5-9B-MLX-4bit"
  --primary-revision "938d8919941c6e7efd3c7150eff7fe9d12afa631"
  --review-model "mlx-community/gemma-4-12B-it-4bit"
  --review-revision "73bcf09092aa277861d5a191b989b666f7f32e8f"
  --segment-policy "${policy}"
  --fps 2
  --chunk-seconds 10
  --overlap-seconds 2
  --max-edge "${max_edge}"
  --max-tokens 4096
  --temperature 0
  --thinking-mode disabled
)
if [[ "${resume:l}" == "y" || "${resume:l}" == "yes" ]]; then
  args+=(--resume)
fi
if [[ -n "${media_file}" ]]; then
  args+=(--media-file "${media_file}")
fi
exec "${PYTHON_BIN}" "${PROJECT_ROOT}/scripts/native_video_pipeline.py" "${args[@]}"
