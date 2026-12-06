#!/usr/bin/env bash
# Offline dry run of the whole daily loop against local Ollama models:
# no OpenRouter spend, no commit, push or upload. Usage: tools/local-loop.sh [YYYY-MM-DD]
# (default: today in Asia/Taipei). The sandbox is kept so the post and audio can be previewed.
set -euo pipefail
cd "$(dirname "$0")/.."

day_date="${1:-$(TZ=Asia/Taipei date +%F)}"

export LLM_API_URL="${LLM_API_URL:-http://127.0.0.1:11434/v1/chat/completions}"
# Model names need a vendor prefix: verification only runs when the generator
# and verifier vendors differ. Create the aliases once with `ollama cp`.
export GEN_MODEL="${LOCAL_GEN_MODEL:-qwen/qwen3:30b-a3b}"
export VERIFY_MODEL="${LOCAL_VERIFY_MODEL:-openai/gpt-oss:20b}"
export VERIFY_MODEL2="$VERIFY_MODEL"
export LOOP_NOW="${day_date}T07:00:00+08:00"
export SSL_CERT_FILE="${SSL_CERT_FILE:-/etc/ssl/cert.pem}"

exec uv run -q --python 3.13.7 --with-requirements tools/requirements-engine.txt \
  python tools/daily-loop.py --dry-run --keep-sandbox
