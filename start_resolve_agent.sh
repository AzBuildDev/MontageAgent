#!/bin/zsh

# Start the shared Claude Code entrypoint for the Montage Agent four-entry
# editing flow and explicit local index maintenance.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
if [[ -x "$SCRIPT_DIR/.venv/bin/python" ]]; then
  PYTHON_BIN="$SCRIPT_DIR/.venv/bin/python"
else
  PYTHON_BIN="$SCRIPT_DIR/vendor/davinci-resolve-mcp/venv/bin/python"
fi
CHECK_SCRIPT="$SCRIPT_DIR/check_resolve_pro_connection.py"
VISION_CHECK_SCRIPT="$SCRIPT_DIR/scripts/check_local_vision.py"
GENERATOR_MODEL="qwen3-vl:8b-instruct"
REVIEW_MODEL="gemma4:12b"
MCP_CONFIG="$SCRIPT_DIR/.claude/montage-mcp.json"
LAUNCH_RESOLVE=0

# Closed argument parsing: --launch-resolve is the only accepted argument, at
# most once, and it must be the sole argument. Anything else is rejected with
# a clear error and a nonzero exit; claude is never started with user argv.
if [[ "$#" -gt 0 ]]; then
  if [[ "$#" -eq 1 && "${1:-}" == "--launch-resolve" ]]; then
    LAUNCH_RESOLVE=1
  else
    echo "不支持的参数：$*" >&2
    echo "用法：$0 [--launch-resolve]" >&2
    exit 2
  fi
fi

if [[ ! -x "$PYTHON_BIN" ]]; then
  echo "Resolve MCP 的 Python 环境不存在：$PYTHON_BIN" >&2
  exit 1
fi

if [[ ! -f "$VISION_CHECK_SCRIPT" ]]; then
  echo "本地视觉检查脚本不存在：$VISION_CHECK_SCRIPT" >&2
  exit 1
fi

if [[ ! -f "$MCP_CONFIG" ]]; then
  echo "Montage MCP 专用配置不存在：$MCP_CONFIG" >&2
  exit 1
fi

echo "正在检查本地视觉模型..."
missing_models=()
for model in "$GENERATOR_MODEL" "$REVIEW_MODEL"; do
  if ! "$PYTHON_BIN" "$VISION_CHECK_SCRIPT" --model "$model" >/dev/null 2>&1; then
    missing_models+=("$model")
  fi
done
if [[ "${#missing_models[@]}" -gt 0 ]]; then
  echo "正在启动 Ollama，并等待本地模型就绪..."
  open -gja Ollama >/dev/null 2>&1 || true
  for model in "${missing_models[@]}"; do
    if ! "$PYTHON_BIN" "$VISION_CHECK_SCRIPT" --model "$model" --wait 20 >/dev/null 2>&1; then
      echo "本地模型未就绪：$model" >&2
      echo "请先运行：ollama pull $model" >&2
      exit 1
    fi
  done
fi
echo "本地视觉模型已就绪：$GENERATOR_MODEL + $REVIEW_MODEL"

if [[ "$LAUNCH_RESOLVE" == "1" ]]; then
  echo "正在打开 DaVinci Resolve，并等待脚本接口就绪..."
  if ! "$PYTHON_BIN" "$CHECK_SCRIPT" --launch --wait 75; then
    echo "Resolve 的脚本接口在 75 秒内没有就绪。" >&2
    echo "请确认 Resolve 设置中的 External scripting using 为 Network，且 MCP 配置中的 RESOLVE_SCRIPT_HOST 是本机当前地址。" >&2
    exit 1
  fi
else
  echo "暂不打开 Resolve；选择剪辑模式后再按需启动。"
fi

CLAUDE_ARGS=(
  --permission-mode dontAsk
  --setting-sources project,local
  --mcp-config "$MCP_CONFIG"
  --strict-mcp-config
)

STARTUP_PROMPT='请先不要执行具体剪辑或分析。只用中文输出下面这段面向用户的文字，然后等待回复：

请选择剪辑入口：

1. 创建剪辑（create）
   先明确你的想法并核对素材覆盖，再承诺成片。

2. 素材发现（discover）
   基于 Windows 只读语义索引中的素材，只推荐索引能支持的成片方向。

3. 参考复刻（remake）
   以一份已核验的本地参考视频为结构、节奏与视觉语法来源，替换为你的素材内容。

4. 混合剪辑（hybrid）
   组合参考视频、你的想法与素材范围，按用户约束、本地素材、参考语法、建议的优先级统一成片。

生产 profile 仅开放：story_montage（故事蒙太奇）、talking_head（口播）、clip_factory（高光切片）；其余 profile 仅用于规划，不承诺生产执行。Windows 只读索引提供语义证据，Mac 是主剪辑端。如果你显式要求维护本地语义索引（建库/更新），也可以执行，但这不是默认剪辑入口。

请回复 1、2、3 或 4，并补充该入口需要的澄清信息。'

# The Claude argv is fixed; the startup prompt is always the final argv and no
# user argument is ever forwarded to claude.
exec claude "${CLAUDE_ARGS[@]}" "$STARTUP_PROMPT"
