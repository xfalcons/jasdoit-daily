#!/usr/bin/env bash
# Offline dry run of the whole daily loop through locally signed-in agent CLIs
# (claude, codex, opencode): no API key, no OpenRouter spend, no commit, push or upload.
# Usage: tools/local-loop.sh [YYYY-MM-DD] (default: today in Asia/Taipei).
# The sandbox is kept so the post and audio can be previewed.
set -euo pipefail
cd "$(dirname "$0")/.."

day_date="${1:-$(TZ=Asia/Taipei date +%F)}"

# Slugs are "<agent>-cli/<model>"; the agent prefix doubles as the vendor, so
# the generator and each verifier must use different agents. An opencode slug may end in
# @<variant>. GLM spends its output budget on reasoning when it must echo a whole
# article (generate, revise), so it only verifies, at @low.
export GEN_MODEL="${LOCAL_GEN_MODEL:-claude-cli/opus}"
export VERIFY_MODEL="${LOCAL_VERIFY_MODEL:-codex-cli/default}"
export VERIFY_MODEL2="${LOCAL_VERIFY_MODEL2:-opencode-cli/zai-coding-plan/glm-5.3@low}"
export LOOP_NOW="${day_date}T07:00:00+08:00"
export SSL_CERT_FILE="${SSL_CERT_FILE:-/etc/ssl/cert.pem}"

exec uv run -q --python 3.13.7 --with-requirements tools/requirements-engine.txt \
  python tools/daily-loop.py --dry-run --keep-sandbox
