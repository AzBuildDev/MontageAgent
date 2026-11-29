#!/bin/zsh

# Start Resolve, wait for its official scripting API, then open Claude Code
# through the official Anthropic/OAuth route instead of the global DeepSeek route.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PYTHON_BIN="$SCRIPT_DIR/vendor/davinci-resolve-mcp/venv/bin/python"
CHECK_SCRIPT="$SCRIPT_DIR/check_resolve_pro_connection.py"
CLAUDE_WRAPPER="$SCRIPT_DIR/scripts/with_official_claude_env.sh"
MCP_CONFIG="$SCRIPT_DIR/.claude/montage-mcp.json"

if [[ ! -x "$PYTHON_BIN" ]]; then
  echo "Resolve MCP environment is missing: $PYTHON_BIN" >&2
  exit 1
fi

if [[ ! -x "$CLAUDE_WRAPPER" ]]; then
  echo "Official Claude wrapper is missing or not executable: $CLAUDE_WRAPPER" >&2
  exit 1
fi

if [[ ! -f "$MCP_CONFIG" ]]; then
  echo "Montage MCP 专用配置不存在：$MCP_CONFIG" >&2
  exit 1
fi

# This entry takes no arguments. Any argument is rejected with a clear error
# and a nonzero exit; no user argv is ever forwarded to Claude.
if [[ "$#" -gt 0 ]]; then
  echo "该入口不接受参数：$*" >&2
  exit 2
fi

echo "Opening DaVinci Resolve and waiting for its scripting API..."
if ! "$PYTHON_BIN" "$CHECK_SCRIPT" --launch --wait 75; then
  echo "Resolve did not become scriptable within 75 seconds." >&2
  echo "Confirm Preferences > System > General > External scripting using is Network and RESOLVE_SCRIPT_HOST matches this Mac." >&2
  exit 1
fi

cat <<'EOF'
Starting Claude Code through the official Anthropic route.
If this says "Not logged in", run:

  scripts/with_official_claude_env.sh

Then complete /login once, exit Claude, and rerun this script.
Before assigning Claude visual batches, run:

  scripts/validate_resolve_workflow.py --claude-vision-canary
EOF

exec "$CLAUDE_WRAPPER" \
  --model sonnet \
  --permission-mode dontAsk \
  --setting-sources project,local \
  --mcp-config "$MCP_CONFIG" \
  --strict-mcp-config
