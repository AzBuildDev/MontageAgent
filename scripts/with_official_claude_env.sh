#!/bin/zsh

# Run Claude Code without the global DeepSeek Anthropic-compatible overrides.
# This lets Claude Code use its normal Anthropic/OAuth/API-key configuration.
set -euo pipefail

unset ANTHROPIC_AUTH_TOKEN
unset ANTHROPIC_BASE_URL
unset ANTHROPIC_MODEL
unset ANTHROPIC_DEFAULT_OPUS_MODEL
unset ANTHROPIC_DEFAULT_SONNET_MODEL
unset ANTHROPIC_DEFAULT_HAIKU_MODEL
unset CLAUDE_CODE_SUBAGENT_MODEL

# Official Claude sessions may use their native image-capable Read tool. The
# project hook otherwise forces text-only DeepSeek sessions through local vision.
export RESOLVE_ALLOW_DIRECT_IMAGE_READ=1

exec claude "$@"
